"""真实 Ollama 方言驱动的 CLI 冒烟(T10-8 真机验收;人工实跑,不进 CI)。

运行(CI 禁网且无 Ollama,故不进 pytest):
    uv run --no-sync python examples/coding_cli_ollama_smoke.py --model qwen3:14b

与 CI 用例的分工:``tests/test_coding_cli.py`` 用 TestModel 锁死 CLI 的转发形态、
审批 y/n 与断电恢复;本脚本验的是「真实方言 + 真实工具调用 + 中文终端输出」这一层,
脚本注入输入(不靠人工演示),跑完打印事件流摘要 / 工具调用统计 / 预算消耗,
供 T10-9 的端到端验收记录直接引用。

前置条件:本机 Ollama 已起且模型已拉取(回环 127.0.0.1:11434),零 API key。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from mainspring.types import RunEvent
from mainspring_coding_tools import (
    CoderREPL,
    SafetyPolicy,
    TerminalSink,
    build_coding_tools,
)

# 直接 `python examples/xxx.py` 时 sys.path[0] 是 examples/,项目根不在路径里;
# 显式补上才能按包路径导入同目录的装配件(pytest 侧由 pythonpath=["."] 天然可导入)。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from examples.coding_cli import (  # noqa: E402
    COMMAND_POLICY,
    build_agent_for,
    build_coder_runner,
    build_command_engine,
    configure_console,
    list_resumable,
)

TASK = (
    "请先读 src/greeting.py,把 hello() 的返回值改成中文问候「你好,发条」,"
    "再用 bash 跑一次 python -c 验证改动;最后用一句话报告改了什么。"
)


class ScriptedInput:
    """按提示符应答:审批一律 y,任务只发一次,其余直接 /quit。

    不预先塞固定个数的 y——真实模型会挂起几次是它自己决定的,给多了会被当成
    新一轮用户输入(第一次实跑里多出来的 6 个 y 让模型连着确认了 6 轮),给少了
    又会在审批交互里 EOF。按提示符分流才是确定性的写法。
    """

    def __init__(self, task: str) -> None:
        self.task = task
        self.sent_task = False
        self.approvals = 0

    async def __call__(self, prompt: str) -> str:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        if "批准?" in prompt:
            self.approvals += 1
            return "y"
        if not self.sent_task:
            self.sent_task = True
            return self.task
        return "/quit"


class CollectSink(TerminalSink):
    """渲染照旧,额外留一份事件给验收摘要。"""

    def __init__(self, write: Any, *, ansi: bool = True) -> None:
        super().__init__(write, ansi=ansi)
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)
        await super().emit(event)


def _mini_repo(root: Path) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "greeting.py").write_text(
        'def hello():\n    return "hello"\n', encoding="utf-8", newline="\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 Ollama 驱动编码 CLI 冒烟")
    parser.add_argument("--model", default="qwen3:14b")
    parser.add_argument("--provider", default="ollama")
    parser.add_argument("--timeout", type=float, default=300.0, help="整轮墙钟上限(秒)")
    args = parser.parse_args(argv)
    configure_console()

    # Windows 上 sqlite 连接随进程退出才释放,TemporaryDirectory 在进程内清理会撞
    # WinError 32;库文件留在系统临时目录由 OS 回收,不让清理异常盖住真机结果。
    with tempfile.TemporaryDirectory(prefix="mainspring-coder-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        _mini_repo(root)
        db = root / "coder.db"
        policy = SafetyPolicy(root)
        tools = build_coding_tools(
            policy,
            engine=build_command_engine("subprocess"),
            command_policy=COMMAND_POLICY,
        )
        runner = build_coder_runner(db, ansi=True)
        sink = CollectSink(sys.stdout.write)
        runner.sink = sink

        async def resumable() -> list[str]:
            return await asyncio.to_thread(list_resumable, db)

        source = ScriptedInput(TASK)
        repl = CoderREPL(
            runner=runner,
            agent_for=lambda name: build_agent_for(
                provider=args.provider, model=name, policy=policy, tools=tools
            ),
            model_name=args.model,
            policy=policy,
            write=sys.stdout.write,
            read_line=source,
            list_resumable=resumable,
            ansi=True,
        )
        try:
            code = asyncio.run(asyncio.wait_for(repl.run(), timeout=args.timeout))
        except TimeoutError:
            print(f"\n超时 {args.timeout}s:本轮真机冒烟未完成", file=sys.stderr)
            return 1

        calls = [event for event in sink.events if event.type == "tool_call"]
        tools_used: dict[str, int] = {}
        for event in calls:
            name = str(event.payload.get("name", "?"))
            tools_used[name] = tools_used.get(name, 0) + 1
        finished = [event for event in sink.events if event.type == "run_finished"]
        usage = finished[-1].payload.get("total_usage", {}) if finished else {}
        approvals = [event for event in sink.events if event.type == "approval_resolved"]
        content = (root / "src" / "greeting.py").read_text(encoding="utf-8")

        print("\n===== T10-8 真机验收摘要 =====")
        print(f"模型: {args.provider}/{args.model}   退出码: {code}")
        print(f"事件 {len(sink.events)} 条,工具调用 {len(calls)} 次")
        print(f"工具分布: {json.dumps(tools_used, ensure_ascii=False)}")
        print(
            f"审批提示 {source.approvals} 次,裁决 {len(approvals)} 次,"
            f"用量 {json.dumps(usage, ensure_ascii=False)}"
        )
        print(f"目标文件结果: {content.strip()!r}")
        print(f"可恢复 run: {list_resumable(db)}")
        changed = "你好,发条" in content
        print(f"改码落地: {'是' if changed else '否(模型未改到目标位置,如实登记)'}")
        print("提示:工具调用为 0 或跑到一半超时,都不算本条验收通过,需换模型重跑。")
        return 0 if calls and code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
