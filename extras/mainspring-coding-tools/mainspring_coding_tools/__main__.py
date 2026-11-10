"""``python -m mainspring_coding_tools`` / ``mainspring-coder`` 的最小安装入口。

本包已发 PyPI,安装后必须有可直接执行的入口;但外挂之间禁止互相 import
(import-linter 的 independence 契约),所以这里只用 core 的内存 store 与
内置 ``LocalEngine``,不引入 session-sqlite / sandbox 两个外挂。

需要「会话持久化 / 断电恢复 / 强隔离沙箱引擎」时,改用仓库内的完整装配件::

    uv run --no-sync python examples/coding_cli.py --db .mainspring/coder.db --engine subprocess

那条路径由应用层注入引擎与 sqlite 后端,能力更全;本入口定位是装完即用的
零额外依赖 REPL(会话仅存活于本进程)。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from pathlib import Path
from typing import Any

from mainspring.config import ModelConfig, ModelSettingsConfig, build_model
from mainspring.runner import Runner

from .cli import CoderREPL, TerminalSink
from .coding import build_coding_agent, build_coding_tools
from .safety import SafetyPolicy
from .shell import CommandPolicy, LocalEngine

__all__ = ["main"]


def _configure_console() -> None:
    """Windows 控制台默认 cp936:显式切 UTF-8,避免中文提示 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(encoding="utf-8", errors="replace")


def _write(text: str) -> None:
    sys.stdout.write(text)


async def _read_line(prompt: str) -> str:
    _write(prompt)
    sys.stdout.flush()
    line = await asyncio.to_thread(sys.stdin.readline)
    if line == "":
        raise EOFError
    return str(line).rstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mainspring-coder",
        description="mainspring 编码智能体(零额外依赖入口:内存会话 + LocalEngine)",
        epilog="需要持久化会话或强隔离引擎请用 examples/coding_cli.py(--db / --engine)。",
    )
    parser.add_argument("--root", default=str(Path.cwd()), help="项目根(路径白名单边界)")
    parser.add_argument("--model", default="qwen3:14b", help="模型名(/model 可切换)")
    parser.add_argument(
        "--provider", default=os.environ.get("MAINSPRING_PROVIDER", "ollama"), help="方言名"
    )
    parser.add_argument("--no-ansi", action="store_true", help="关闭颜色转义")
    args = parser.parse_args(argv)
    _configure_console()

    policy = SafetyPolicy(Path(args.root).resolve())
    engine = LocalEngine()
    engine.check_available()
    tools = build_coding_tools(
        policy,
        engine=engine,
        # 引擎最小环境不继承宿主;透传 PATH 才能找到 python / pytest / git
        command_policy=CommandPolicy(env_allowlist=("PATH",)),
    )
    runner = Runner(sink=TerminalSink(_write, ansi=not args.no_ansi))

    def agent_for(name: str) -> Any:
        chat = build_model(
            ModelConfig(
                provider=args.provider,
                model=name,
                settings=ModelSettingsConfig(temperature=0.0, max_output_tokens=4096),
            )
        )
        return build_coding_agent(chat, tools, policy)

    repl = CoderREPL(
        runner=runner,
        agent_for=agent_for,
        model_name=args.model,
        policy=policy,
        write=_write,
        read_line=_read_line,
        ansi=not args.no_ansi,
    )
    try:
        return asyncio.run(repl.run())
    except KeyboardInterrupt:
        sys.stdout.write("\n已中断\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
