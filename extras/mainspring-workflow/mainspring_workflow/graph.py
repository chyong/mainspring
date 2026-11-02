"""图编排:条件边、并行 fan-out + reducer、handoff 收口;所有执行都落到 core Runner。

设计小节(T4-2):

1. **节点只做两件事**:准备输入 → 调 core(AgentNode 走 `Runner.run`,FunctionNode 走
   普通函数);节点不拥有运行时,会话 / Hook / 追踪全部来自传入的 Runner 与 Agent;
2. **状态是一条浅拷贝链**:串行节点原地写 state;fan-out 每个分支拿独立浅拷贝,只回传
   输出,reducer 按声明顺序聚合——50 路并发也不会因共享 dict 丢结果;
3. **路由优先级**:节点显式 next > 条件边 router > 静态边 > 隐式插入顺序;
4. **handoff 在节点结束后收口**:目标 agent 立刻执行,调用者终答被覆盖,工作流以目标
   结论收尾(控制权转移,不是委托);
5. **循环有硬上限**:`max_steps` 防状态机写错导致死循环,超限报错而不是挂住。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from mainspring.agent import Agent
from mainspring.runner import Runner
from mainspring.session import Session
from mainspring.types import Usage

from .context import (
    WorkflowContext,
    WorkflowError,
    WorkflowResult,
    handoff_tool,
    reset_context,
    run_child,
    set_context,
    text_of,
    with_tools,
)

__all__ = [
    "AgentNode",
    "FunctionNode",
    "NodeOutcome",
    "ParallelNode",
    "Workflow",
    "WorkflowError",
    "WorkflowResult",
]

Router = Callable[[dict[str, Any]], str | Awaitable[str | None] | None]


@dataclass
class NodeOutcome:
    """单节点出口:输出值 + 用量 + 子 run 标识 + 可选的显式下一跳。"""

    output: Any
    usage: Usage = field(default_factory=Usage)
    run_id: str | None = None
    next_node: str | None = None


class Node(Protocol):
    """图节点协议(只要求名字与执行方法)。"""

    name: str

    async def run(self, ctx: WorkflowContext, state: dict[str, Any]) -> NodeOutcome: ...


class FunctionNode:
    """纯函数节点:读 state、算输出;异步函数直接 await,同步函数原样调用。"""

    def __init__(
        self,
        name: str,
        func: Callable[[dict[str, Any]], Any],
        *,
        output_key: str = "output",
    ) -> None:
        self.name = name
        self.func = func
        self.output_key = output_key

    async def run(self, ctx: WorkflowContext, state: dict[str, Any]) -> NodeOutcome:
        value = self.func(state)
        if inspect.isawaitable(value):
            value = await value
        state[self.output_key] = value
        return NodeOutcome(output=value)


class AgentNode:
    """Agent 节点:子 run 挂到根 run 下,结论文本写回 state。

    handoff_targets 非空时给 agent 附加对应的 handoff 工具(控制权转移的登记入口);
    input_fn 缺省读 state["input"] 并 str() 化;session 缺省为新鲜会话(子 agent 上下文
    隔离),给了就复用。
    """

    def __init__(
        self,
        agent: Agent,
        *,
        name: str | None = None,
        input_fn: Callable[[dict[str, Any]], str] | None = None,
        output_key: str = "output",
        deps: Any = None,
        session: Session | None = None,
        handoff_targets: Sequence[Agent] = (),
    ) -> None:
        self.agent = agent
        self.name = name or agent.name
        self.input_fn = input_fn
        self.output_key = output_key
        self.deps = deps
        self.session = session
        self.handoff_targets = tuple(handoff_targets)

    async def run(self, ctx: WorkflowContext, state: dict[str, Any]) -> NodeOutcome:
        agent = self.agent
        if self.handoff_targets:
            agent = with_tools(
                agent, [handoff_tool(target, ctx) for target in self.handoff_targets]
            )
        value = self.input_fn(state) if self.input_fn is not None else state.get("input", "")
        if not isinstance(value, str):
            value = str(value)
        result = await run_child(ctx, agent, value, deps=self.deps, session=self.session)
        text = text_of(result)
        state[self.output_key] = text
        return NodeOutcome(output=text, usage=result.usage, run_id=result.run_id)


class ParallelNode:
    """fan-out:分支并发执行(独立浅拷贝 state),按声明顺序 reducer 汇聚。"""

    def __init__(
        self,
        name: str,
        branches: Sequence[Node],
        reducer: Callable[[list[Any]], Any],
        *,
        max_concurrency: int = 50,
        output_key: str = "output",
    ) -> None:
        if not branches:
            raise WorkflowError(f"并行节点 {name} 至少需要一个分支")
        if max_concurrency < 1:
            raise WorkflowError("max_concurrency 必须 >= 1")
        self.name = name
        self.branches = tuple(branches)
        self.reducer = reducer
        self.max_concurrency = max_concurrency
        self.output_key = output_key

    async def run(self, ctx: WorkflowContext, state: dict[str, Any]) -> NodeOutcome:
        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def run_branch(branch: Node) -> Any:
            async with semaphore:
                # 浅拷贝隔离并发分支;分支对拷贝的写入被丢弃——只有输出经 reducer 聚合,
                # 汇聚结果由本节点统一写回 state,分支间不会互相覆盖
                branch_state = dict(state)
                outcome = await branch.run(ctx, branch_state)
                return outcome.output

        try:
            outputs = await asyncio.gather(*(run_branch(branch) for branch in self.branches))
        except Exception as exc:
            raise WorkflowError(
                f"并行节点 {self.name} 分支失败:{type(exc).__name__}: {exc}"
            ) from exc
        merged = self.reducer(list(outputs))
        state[self.output_key] = merged
        return NodeOutcome(output=merged)


class Workflow:
    """图执行器:节点 / 边 / 条件边 + 根 run 用量归集。"""

    def __init__(
        self,
        name: str = "workflow",
        *,
        runner: Runner,
        max_steps: int = 1000,
    ) -> None:
        self.name = name
        self.runner = runner
        self.max_steps = max_steps
        self._nodes: dict[str, Node] = {}
        self._order: list[str] = []
        self._edges: dict[str, str] = {}
        self._routers: dict[str, Router] = {}
        self._entry: str | None = None

    # ---------------------------------------------------------------- 构图

    def add_node(self, node: Node) -> Workflow:
        if node.name in self._nodes:
            raise WorkflowError(f"节点名重复:{node.name}")
        self._nodes[node.name] = node
        self._order.append(node.name)
        if self._entry is None:
            self._entry = node.name
        return self

    def add_function(
        self, name: str, func: Callable[[dict[str, Any]], Any], *, output_key: str = "output"
    ) -> Workflow:
        return self.add_node(FunctionNode(name, func, output_key=output_key))

    def add_agent(
        self,
        agent: Agent,
        *,
        name: str | None = None,
        input_fn: Callable[[dict[str, Any]], str] | None = None,
        output_key: str = "output",
        deps: Any = None,
        session: Session | None = None,
        handoff_targets: Sequence[Agent] = (),
    ) -> Workflow:
        return self.add_node(
            AgentNode(
                agent,
                name=name,
                input_fn=input_fn,
                output_key=output_key,
                deps=deps,
                session=session,
                handoff_targets=handoff_targets,
            )
        )

    def add_parallel(
        self,
        name: str,
        branches: Sequence[Node],
        reducer: Callable[[list[Any]], Any],
        *,
        max_concurrency: int = 50,
        output_key: str = "output",
    ) -> Workflow:
        return self.add_node(
            ParallelNode(
                name,
                branches,
                reducer,
                max_concurrency=max_concurrency,
                output_key=output_key,
            )
        )

    def add_edge(self, source: str, target: str) -> Workflow:
        self._edges[source] = target
        return self

    def add_conditional_edge(self, source: str, router: Router) -> Workflow:
        self._routers[source] = router
        return self

    def set_entry(self, name: str) -> Workflow:
        self._entry = name
        return self

    # ---------------------------------------------------------------- 执行

    async def run(self, workflow_input: str, *, deps: Any = None) -> WorkflowResult:
        """执行整张图:输入写入 state["input"];执行期间挂 contextvar,结束(含异常)恢复。"""
        if self._entry is None:
            raise WorkflowError("工作流没有任何节点")
        self._validate()
        ctx = WorkflowContext(runner=self.runner, deps=deps)
        token = set_context(ctx)
        try:
            return await self._run(ctx, workflow_input)
        finally:
            reset_context(token)

    async def _run(self, ctx: WorkflowContext, workflow_input: str) -> WorkflowResult:
        state: dict[str, Any] = {"input": workflow_input}
        current: str | None = self._entry
        last_output: Any = None
        path: list[str] = []
        steps = 0

        while current is not None:
            if current not in self._nodes:
                raise WorkflowError(
                    f"路由到未知节点 {current};已走路径:{' -> '.join(path) or '(空)'}"
                )
            steps += 1
            if steps > self.max_steps:
                raise WorkflowError(
                    f"工作流超过 {self.max_steps} 步仍未结束,疑似死循环;路径:{' -> '.join(path)}"
                )
            path.append(current)
            outcome = await self._nodes[current].run(ctx, state)
            last_output = outcome.output
            ctx.node_outputs[current] = outcome.output

            handoff = ctx.consume_handoff()
            if handoff is not None:
                target, message = handoff
                ctx.handoffs.append((current, target.name))
                result = await run_child(ctx, target, message)
                last_output = text_of(result)
                state["output"] = last_output
                ctx.node_outputs[f"{current}->{target.name}"] = last_output
                break  # 控制权已转移:调用者终答作废,以目标结论收尾

            current = await self._next_node(current, outcome, state)

        return WorkflowResult(
            run_id=ctx.root_run_id,
            output=last_output,
            state=state,
            usage=ctx.usage,
            node_outputs=dict(ctx.node_outputs),
            agent_run_ids=list(ctx.agent_run_ids),
            handoffs=list(ctx.handoffs),
        )

    async def _next_node(
        self, current: str, outcome: NodeOutcome, state: dict[str, Any]
    ) -> str | None:
        if outcome.next_node is not None:
            return outcome.next_node
        router = self._routers.get(current)
        if router is not None:
            target = router(state)
            if inspect.isawaitable(target):
                target = await target
            return target
        if current in self._edges:
            return self._edges[current]
        index = self._order.index(current)
        return self._order[index + 1] if index + 1 < len(self._order) else None

    def _validate(self) -> None:
        assert self._entry is not None
        if self._entry not in self._nodes:
            raise WorkflowError(f"入口节点 {self._entry} 不存在")
        for source, target in self._edges.items():
            if source not in self._nodes or target not in self._nodes:
                raise WorkflowError(f"边 {source} -> {target} 引用了不存在的节点")
        for source in self._routers:
            if source not in self._nodes:
                raise WorkflowError(f"条件边挂在不存在的节点:{source}")
