"""mainspring-coder 命令行入口(T10-8 装配层):模型 / 后端 / 策略都在这里进场。

运行:
    uv run --no-sync python examples/coding_cli.py --model qwen3:14b
    uv run --no-sync python examples/coding_cli.py --root . --db .mainspring/coder.db

为什么装配层放在 examples/ 而不是外挂包内:CLI 需要 session-sqlite 后端,而
import-linter 的 independence 契约禁止 extras 之间互 import。把「知道有哪些外挂」
这件事留在本文件(应用层),``mainspring_coding_tools.cli`` 就只认注入进来的
``Runner`` 与回调——core 零改动、外挂零交叉依赖,两端只经 ``backends`` 字典
间接装配(与 core.config 的既有口径一致)。M10 的 server 复用同一个装配件,
换掉的只是渲染层。

命令:/new 新会话 /resume [run_id] 恢复 /model <name> 换模型 /quit 退出;
Ctrl+C 落库后重启用 /resume 续跑(core 的取消收口 + Runner.shutdown)。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from mainspring.agent import Agent
from mainspring.config import (
    ModelConfig,
    ModelSettingsConfig,
    SessionConfig,
    build_model,
    build_store,
)
from mainspring.runner import Runner
from mainspring_coding_tools import (
    CoderREPL,
    CommandPolicy,
    LocalEngine,
    SafetyPolicy,
    TerminalSink,
    build_coding_agent,
    build_coding_tools,
)
from mainspring_session_sqlite import backend_factory, open_sqlite

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / ".mainspring" / "coder.db"
_RESUMABLE = ("running", "pending", "cancelled")

# M8 引擎在装配层选型:默认 subprocess(①防误伤,全平台零第三方依赖)。
# coding-tools 自身不 import sandbox(extras independence 红线),引擎实例只能
# 从这里送进去;传到 bash 工具的引擎决定「能干什么」的隔离档位。
# sandbox 是可选外挂:延迟到选型时 import,本文件在未装沙箱的环境仍可被引用。
_ENGINE_NAMES = ("bwrap", "job", "local", "seatbelt", "subprocess")

# 沙箱引擎的最小环境不继承宿主变量;bash 工具要能找到 python / pytest / git,
# 因此在装配层显式白名单透传 PATH(强隔离引擎同样需要,否则命令一律 not found)。
COMMAND_POLICY = CommandPolicy(env_allowlist=("PATH",))


def build_command_engine(name: str) -> Any:
    """按名字构造引擎并做注册期能力探测:平台不支持 / 缺 bwrap 立即显式报错。

    不静默降级(与 M8 能力标志纪律一致):选了 ``bwrap`` 却跑在没有 bubblewrap
    的机器上,装配期就红,而不是悄悄退回本机直跑。
    """
    if name == "local":
        return LocalEngine()
    if name == "job":
        from mainspring_sandbox import WindowsJobEngine

        engine: Any = WindowsJobEngine()
        engine.check_available()
        return engine
    from mainspring_sandbox import BwrapEngine, SeatbeltEngine, SubprocessEngine

    factories: dict[str, Any] = {
        "subprocess": SubprocessEngine,
        "bwrap": BwrapEngine,
        "seatbelt": SeatbeltEngine,
    }
    factory = factories.get(name)
    if factory is None:
        raise SystemExit(f"未知引擎:{name};可选:{', '.join(_ENGINE_NAMES)}")
    engine = factory()
    engine.check_available()
    return engine


def configure_console() -> None:
    """Windows 控制台默认 cp936,中文提示会 UnicodeEncodeError:显式切 UTF-8。

    errors="replace" 兜底重定向到不支持 UTF-8 的宿主;reconfigure 不存在
    (被 monkeypatch 的 StringIO 等)时静默跳过,不影响测试替身。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="replace")


def list_resumable(db: Path) -> list[str]:
    """查本进程拥有的后端,给出可恢复 run_id(按落库时间升序,最后一个即最近一次)。

    这是装配层的后端知识,不下沉到 CLI:CLI 只调用注入的 ``list_resumable`` 回调。
    进程被 kill 后内存里的 last_run_id 没了,正是靠这里把断电前的 run 找回来。
    """
    if not db.exists():
        return []
    with sqlite3.connect(db) as connection:
        placeholders = ",".join("?" for _ in _RESUMABLE)
        rows = connection.execute(
            f"SELECT run_id FROM runs WHERE status IN ({placeholders}) ORDER BY saved_at",
            _RESUMABLE,
        ).fetchall()
    return [str(row[0]) for row in rows]


def build_coder_runner(db: Path, *, write: Any = None, ansi: bool = True) -> Runner:
    """唯一间接装配通道:后端工厂注册进 backends,store / checkpoint 同源同文件。"""
    store = build_store(
        SessionConfig(backend="sqlite", path=str(db)),
        backends={"sqlite": backend_factory},
    )
    _, checkpoint = open_sqlite(db)
    sink = TerminalSink(write or sys.stdout.write, ansi=ansi)
    return Runner(store=store, checkpoint=checkpoint, sink=sink)


def build_agent_for(
    *,
    provider: str,
    model: str,
    policy: SafetyPolicy,
    tools: list[Any],
) -> Agent:
    """模型方言在这里选,CLI 只拿到一个构造好的 Agent。"""
    chat = build_model(
        ModelConfig(
            provider=provider,
            model=model,
            settings=ModelSettingsConfig(temperature=0.0, max_output_tokens=4096),
        )
    )
    return build_coding_agent(chat, tools, policy)


async def read_line(prompt: str) -> str:
    """stdin 不阻塞事件循环;EOF 转 EOFError 让 REPL 正常收尾。"""
    sys.stdout.write(prompt)
    sys.stdout.flush()
    line = await asyncio.to_thread(sys.stdin.readline)
    if line == "":
        raise EOFError
    return line.rstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="mainspring-coder 编码智能体终端")
    parser.add_argument("--root", default=str(ROOT), help="项目根(路径白名单边界)")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="会话 / 快照 sqlite 文件")
    parser.add_argument("--model", default="qwen3:14b", help="模型名(/model 可切换)")
    parser.add_argument(
        "--provider", default=os.environ.get("MAINSPRING_PROVIDER", "ollama"), help="方言名"
    )
    parser.add_argument(
        "--engine",
        default="subprocess",
        choices=list(_ENGINE_NAMES),
        help=(
            "bash 工具的沙箱引擎(默认 subprocess ①防误伤;bwrap/seatbelt 为强隔离档,"
            "job 为 Windows Job Object 进程树熔断档,仅 Windows)"
        ),
    )
    parser.add_argument("--no-ansi", action="store_true", help="关闭颜色转义")
    args = parser.parse_args(argv)
    configure_console()

    policy = SafetyPolicy(Path(args.root).resolve())
    tools = build_coding_tools(
        policy,
        engine=build_command_engine(args.engine),
        command_policy=COMMAND_POLICY,
    )
    db = Path(args.db)
    runner = build_coder_runner(db, ansi=not args.no_ansi)

    async def resumable() -> list[str]:
        return await asyncio.to_thread(list_resumable, db)

    repl = CoderREPL(
        runner=runner,
        agent_for=lambda name: build_agent_for(
            provider=args.provider, model=name, policy=policy, tools=tools
        ),
        model_name=args.model,
        policy=policy,
        write=sys.stdout.write,
        read_line=read_line,
        list_resumable=resumable,
        ansi=not args.no_ansi,
    )
    try:
        return asyncio.run(repl.run())
    except KeyboardInterrupt:
        # asyncio.run 收到真实 SIGINT 时会取消主任务,REPL 内的 _interrupt 未必有机会
        # 执行;core 的取消收口(_cancel)已把 cancelled 快照落库,这里只补一句可操作提示。
        sys.stdout.write("\n已中断:快照已落库,重启本命令后用 /resume 恢复\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
