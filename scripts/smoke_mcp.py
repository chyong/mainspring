"""T4-1 真机冒烟:社区 MCP server 端到端(带外挂 → 真子进程 → 真工具调用)。

用法:
    uv run python scripts/smoke_mcp.py                 # 跑所有「本机命令可用」的目标
    uv run python scripts/smoke_mcp.py --only filesystem
    uv run python scripts/smoke_mcp.py --write docs/mcp-smoke.md

为什么要有这个脚本:T4-1 的验收①是「接 2 个社区 server 跑通端到端」,而 `tests/test_mcp.py`
只能用**假 server**(CI 不能拉 npx / uvx)。真机结论若只留在执行记录的文字里,下次谁都不敢
说自己复现过——T3-9 的 `smoke_reasoning.py`、T4-4 的 `smoke_otel_jaeger.py` 是同一把剪刀。

口径三条:
1. **缺命令就明说「跳过」**:表格里少一行和「跑过了没记」长得一样,含糊比缺行更坑;
2. **探针要真读结果**:不是「握手成功就算过」,而是调一个工具、断言返回里能看到我们放进去的东西;
3. **零 key**:两个 server 都跑在本地子进程里,唯一的外部依赖是联网拉包(npx / uvx 首次下载)。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from mainspring.tool import ToolRegistry
from mainspring.types import ToolCall
from mainspring_mcp import MCPError, register_mcp_tools, stdio_client

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Server:
    """一个待验社区 server:启动命令与探针显式写死,不靠「应该能起来」猜。"""

    key: str
    label: str
    command: str  # 启动器:npx / uvx,缺了就整行跳过
    argv: tuple[str, ...]
    probe_tool: str  # 工具名后缀(注册后会带 <server>__ 前缀)
    probe_args: dict[str, str] = field(default_factory=dict)
    expect: str = ""  # 返回里必须出现的字符串(空则只看 is_error)


@dataclass
class Result:
    """单个 server 的探针结论。status 三态:通过 / 失败 / 跳过;detail 给可复现的失败现场。"""

    server: Server
    status: str  # 通过 / 失败 / 跳过
    tools: int = 0
    probe: str = ""
    detail: str = ""
    elapsed: float = 0.0


def _targets(workdir: Path) -> list[Server]:
    """探针目标定义。expect 是锚点断言:filesystem 读我们预写进 workdir 的 hello.txt,
    fetch 抓 example.com(正文恒为 Example Domain)——锚点都强绑定返回内容,而非仅握手成功。
    """
    return [
        Server(
            key="filesystem",
            label="filesystem(读写本地目录,14 工具)",
            command="npx",
            argv=("npx", "-y", "@modelcontextprotocol/server-filesystem", str(workdir)),
            probe_tool="list_directory",
            probe_args={"path": str(workdir)},
            expect="hello.txt",
        ),
        Server(
            key="fetch",
            label="fetch(抓网页转 markdown)",
            command="uvx",
            argv=("uvx", "mcp-server-fetch"),
            probe_tool="fetch",
            probe_args={"url": "https://example.com"},
            expect="Example Domain",
        ),
    ]


async def _run_one(server: Server) -> Result:
    """跑一个 server 的端到端:握手 → 注册工具 → 探针调用 → 断言锚点。

    任何失败都转成 Result 返回而不抛出——单点失败不拖垮其余目标;失败现场写入 detail,
    让表格里每一行都能独立解释自己为什么不是「通过」。
    """
    if shutil.which(server.command) is None:
        return Result(server=server, status="跳过", detail=f"缺 {server.command}")

    result = Result(server=server, status="失败")
    started = time.perf_counter()
    client = stdio_client(list(server.argv), name=server.key)
    try:
        await client.connect()
        registry = ToolRegistry()
        registered = await register_mcp_tools(registry, client)
        result.tools = len(registered)

        name = f"{server.key}__{server.probe_tool}"
        if name not in registry:
            result.detail = (
                f"未注册 {name};可用:{', '.join(sorted(s.name for s in registry.specs))}"
            )
            return result

        probe = await registry.execute(
            ToolCall(
                id="probe", name=name, arguments=json.dumps(server.probe_args, ensure_ascii=False)
            )
        )
        text = str(probe.content)
        result.probe = f"{server.probe_tool}({_short(server.probe_args)})"
        if probe.is_error:
            result.detail = f"探针返回 is_error:{text[:120]}"
            return result
        if server.expect and server.expect not in text:
            result.detail = f"返回里没有 {server.expect!r}:{text[:120]}"
            return result
        result.status = "通过"
        result.detail = "端到端:握手 → tools/list → tools/call"
        return result
    except (MCPError, OSError, TimeoutError) as exc:
        result.detail = f"{type(exc).__name__}: {str(exc)[:160]}"
        return result
    finally:
        result.elapsed = time.perf_counter() - started
        # 关连接失败不该盖掉上面的判定:被验的是「工具能不能用」,不是「子进程收得干不干净」
        with contextlib.suppress(Exception):
            await client.aclose()


def _short(args: dict[str, str]) -> str:
    """探针参数压成一行:表格里换行会把整张表拆散。"""
    return ", ".join(f"{k}={str(v)[:28]}" for k, v in args.items()).replace("\n", " ")


def _render(results: list[Result]) -> list[str]:
    """结果压成 Markdown 表行;单元格内的换行与竖线做转义,防止把表格拆散。"""
    lines = [
        "| server | 传输 | 工具数 | 探针 | 结果 | 耗时 | 说明 |",
        "|---|---|---|---|---|---|---|",
    ]
    for result in results:
        cells = [
            result.server.key,
            "stdio(子进程)",
            str(result.tools) if result.tools else "—",
            result.probe or "—",
            result.status,
            f"{result.elapsed:.1f}s" if result.elapsed else "—",
            (result.detail or "—").replace("\n", " ").replace("|", "\\|"),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


async def main(argv: list[str] | None = None) -> int:
    """入口:建临时工作目录 → 逐个探针 → 打结果表;--write 时把表落盘成 Markdown 存档。

    退出码:仅「失败」计 1,「跳过」(本机缺 npx / uvx)不算——机器缺件不是被测代码的错。
    """
    parser = argparse.ArgumentParser(description="社区 MCP server 真机冒烟")
    parser.add_argument("--only", action="append", help="只跑指定 server(可重复)")
    parser.add_argument("--write", help="把结果表写入该 Markdown 文件")
    args = parser.parse_args(argv)

    workdir = Path(tempfile.mkdtemp(prefix="mainspring_mcp_"))
    (workdir / "hello.txt").write_text("mainspring mcp smoke\n", encoding="utf-8")

    targets = [s for s in _targets(workdir) if not args.only or s.key in args.only]
    results = [await _run_one(server) for server in targets]

    print(f"工作目录:{workdir}\n")
    for line in _render(results):
        print(line)

    passed = sum(1 for r in results if r.status == "通过")
    failed = sum(1 for r in results if r.status == "失败")
    skipped = sum(1 for r in results if r.status == "跳过")
    print(f"\n通过 {passed} · 失败 {failed} · 跳过 {skipped}(跳过不计入通过)")

    if args.write:
        table = "\n".join(_render(results))
        Path(args.write).write_text(
            "# MCP 社区 server 真机冒烟(T4-1)\n\n"
            f"复现:`uv run python scripts/smoke_mcp.py`\n\n{table}\n\n"
            "跳过 = 本机没装对应启动器(npx / uvx),不是通过。\n",
            encoding="utf-8",
        )
        print(f"已写入 {args.write}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
