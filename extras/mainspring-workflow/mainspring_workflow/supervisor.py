"""Supervisor:一个调度 agent + 若干 worker,用 handoff 做控制权转移。

与 agents-as-tools 的差别(T4-2 设计小节):

- 委托(agent_as_tool):worker 在调用者的 run 内部执行,结果回填成工具输出,主 run 继续;
- handoff(本模块):调度 agent 只做决策,**worker 拿到控制权后独立执行**,调度 agent 的
  终答不进入结果;worker 结论再交回调度 agent 进行下一轮判断,直到调度 agent 不再转交。

所有子 run 都经 core Runner(`RunConfig.parent_run_id = 根 run`),用量归集到
`SupervisorResult.usage`;worker 不带会话,避免跨专家上下文污染。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from mainspring.agent import Agent
from mainspring.runner import Runner
from mainspring.types import Usage

from .context import (
    WorkflowContext,
    handoff_tool,
    reset_context,
    run_child,
    set_context,
    text_of,
    with_tools,
)

__all__ = ["Supervisor", "SupervisorResult"]


@dataclass
class SupervisorResult:
    """Supervisor 出口:最终结论 + 归集用量 + 委派记录。"""

    run_id: str
    output: str
    usage: Usage
    rounds: int
    worker_runs: list[tuple[str, str]] = field(default_factory=list)
    handoffs: list[tuple[str, str]] = field(default_factory=list)
    exhausted: bool = False


class Supervisor:
    """调度 agent + workers:决策交给模型,执行交给 core Runner。

    每轮给调度 agent 附加指向各 worker 的 handoff 工具后跑一遍;它调用 handoff 就执行
    对应 worker,结论拼进下一轮 prompt;不再转交即收尾。max_rounds 是硬上限:轮次用尽
    仍想转交时标记 exhausted 并以最后一轮 worker 结论收尾,不报错也不挂住。
    """

    def __init__(
        self,
        supervisor: Agent,
        workers: Sequence[Agent],
        *,
        runner: Runner,
        max_rounds: int = 5,
        deps: Any = None,
    ) -> None:
        if not workers:
            raise ValueError("Supervisor 至少需要一个 worker")
        if max_rounds < 1:
            raise ValueError("max_rounds 必须 >= 1")
        self.supervisor = supervisor
        self.workers = tuple(workers)
        self.runner = runner
        self.max_rounds = max_rounds
        self.deps = deps

    async def run(self, task: str) -> SupervisorResult:
        ctx = WorkflowContext(runner=self.runner, deps=self.deps)
        token = set_context(ctx)
        try:
            return await self._run(ctx, task)
        finally:
            reset_context(token)

    async def _run(self, ctx: WorkflowContext, task: str) -> SupervisorResult:
        dispatcher = with_tools(
            self.supervisor, [handoff_tool(worker, ctx) for worker in self.workers]
        )
        transcript: list[tuple[str, str]] = []
        output = ""
        rounds = 0
        exhausted = False

        for _ in range(self.max_rounds):
            rounds += 1
            result = await run_child(ctx, dispatcher, _prompt(task, transcript))
            output = text_of(result)
            handoff = ctx.consume_handoff()
            if handoff is None:
                break
            target, message = handoff
            ctx.handoffs.append((self.supervisor.name, target.name))
            worker_result = await run_child(ctx, target, message)
            worker_text = text_of(worker_result)
            transcript.append((target.name, worker_text))
            output = worker_text
        else:
            exhausted = True  # 轮次用尽仍想转交:以最后一轮 worker 结论收尾

        return SupervisorResult(
            run_id=ctx.root_run_id,
            output=output,
            usage=ctx.usage,
            rounds=rounds,
            worker_runs=transcript,
            handoffs=list(ctx.handoffs),
            exhausted=exhausted,
        )


def _prompt(task: str, transcript: list[tuple[str, str]]) -> str:
    """首轮直接给任务;之后把已完成委派的 (worker, 结论) 拼进 prompt,供调度 agent
    判断继续转交还是收尾。
    """
    if not transcript:
        return task
    lines = ["", "已完成的委派(可用于判断是否收尾):"]
    lines.extend(f"- {name}:{text}" for name, text in transcript)
    return f"{task}\n" + "\n".join(lines)
