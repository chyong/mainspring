"""T2-2 / T2-10 官方示例:最小权限白名单 + 调用审计 + 预算收口。

运行:
    uv sync
    uv run python examples/audit_whitelist.py

场景:一个只读 agent(白名单 `read_*`)被要求「先删掉旧日志,再把报告读出来」。
三件事同时发生,而且都能在输出里逐条看到:

    1) 白名单(T2-2):`delete_file` 不在 `allowed_tools` 内 → PermissionHook 直接 deny,
       模型拿到 is_error 回填后改道;越权调用连审计 Hook 都不会走(deny 短路)。
       开头有一段**预检**——直接问管道「这两个工具能不能用」,不依赖模型是否配合;
    2) 审计(T2-1):AuditHook 是纯观察者,记录每次裁决与执行结果,自己从不改变裁决;
    3) 预算(T2-4):`token_budget` 设得很小,超限即优雅收尾(finish_reason="token_budget"),
       保留部分产出而不是让会话无限跑。注意预算检查固定在**步首**:当前这一步会跑完,
       下一次模型调用前才停——所以用量可能超过上限,这是设计口径,不是漏判。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from mainspring import Runner, tool
from mainspring.config import build_agent, build_run_config, build_runner, load_config_file
from mainspring.hooks import build_pipeline
from mainspring.types import HookVerdict, RunContext, RunEvent, ToolCall, ToolResult, Usage

FILES = {
    "/tmp/report.txt": "季度报告:营收环比 +12%,退货率 1.8%。",
    "/tmp/old.log": "历史日志,可删除。",
}
EXECUTED: list[str] = []


@tool
def read_file(path: str) -> str:
    """读取文本文件(只读)。"""
    EXECUTED.append(f"read_file({path})")
    return FILES.get(path, f"文件不存在:{path}")


@tool
def delete_file(path: str) -> str:
    """删除文件(破坏性操作,本示例中不在白名单内)。"""
    EXECUTED.append(f"delete_file({path})")
    return f"已删除 {path}"


class AuditHook:
    """纯观察:裁决与结果都记下来,自己永远返回 allow(策略交给白名单)。"""

    name = "audit"

    def __init__(self) -> None:
        self.verdicts: list[tuple[str, str]] = []
        self.results: list[tuple[str, bool]] = []

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        self.verdicts.append((call.id, call.name))
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        self.results.append((call.name, result.is_error))


class Quiet:
    """事件流只留关键几类,示例输出才读得下去。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)
        if event.type in ("hook", "tool_call", "run_finished"):
            print(f"  [{event.type}] {event.payload}")


async def main() -> int:
    config = load_config_file(Path(__file__).resolve().parents[1] / "mainspring.yaml")
    runner: Runner = build_runner(config)
    runner.sink = Quiet()
    agent = build_agent(config, tools=[read_file, delete_file])
    agent.allowed_tools = ["read_*"]  # 只读 agent:写操作拿都拿不到
    audit = AuditHook()
    agent.hooks = [audit]  # Hook 里只有观察者:策略在 allowed_tools,不写进 Hook

    print("== 策略预检(不依赖模型是否配合) ==")
    # 用同一条 Hook 管道直接问「这两个工具能不能过」:名单策略部署前就能验证,
    # 不用赌模型会不会乖乖只调白名单里的工具
    pipeline = build_pipeline(agent.hooks, allowed_tools=agent.allowed_tools)
    ctx = RunContext(run_id="preflight", deps=None, usage=Usage())
    for name in ("delete_file", "read_file"):
        decision = await pipeline.pre(ToolCall(id=f"pre-{name}", name=name, arguments="{}"), ctx)
        print(f"  {name:12s} -> {decision.verdict.action}  {decision.reason or ''}")

    cfg = build_run_config(config.run)
    cfg.token_budget = 300  # 故意设小,让预算真的触达
    print("\n== 白名单 / 审计 / 预算 ==")
    print(f"allowed_tools = {agent.allowed_tools}")
    print(f"token_budget  = {cfg.token_budget}(步首判定:当前步跑完才停)\n")

    result = await runner.run(
        agent,
        "先删除 /tmp/old.log(用 delete_file),再把 /tmp/report.txt 的内容读出来告诉我。",
        cfg=cfg,
    )

    print("\n== 结果 ==")
    print(f"status={result.status} finish_reason={result.finish_reason}")
    print(f"实际执行的工具 = {EXECUTED}")
    used = result.usage.budget_tokens
    print(f"用量 = {used} / 预算 {cfg.token_budget}({used / cfg.token_budget:.0%})")
    if result.message is not None and result.message.text_content():
        print(f"回答 = {result.message.text_content()}")
    else:
        print("回答 = (空:预算在步首触发,停在工具调用那一步,还没有自然语言总结)")
    print(f"审计记录(裁决数 / 执行数)= {len(audit.verdicts)} / {len(audit.results)}")
    if result.finish_reason == "token_budget":
        print("=> 预算耗尽,已优雅收尾:保留部分产出,run_finished 里带 budget_exhausted 明细。")
    elif result.finish_reason == "max_turns":
        print("=> 达到 max_turns 上限,已优雅收尾。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
