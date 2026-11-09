"""T8-2 示例:工具执行隔离——进程内 vs 沙箱对照(ADR-013)。

不调模型、零 API 成本:直接在工具层演示三层边界的最外层「能干什么」。

    场景 1(对照):同一 write_note 工具,进程内执行白名单外落盘成功(全宿主权限),
    沙箱执行在系统调用前被拦,文件根本不存在;
    场景 2(超时):慢工具沙箱执行超时即 terminate 子进程(真取消,无残留)——
    进程内同步工具超时只是「放弃等待」,线程会跑到自然结束;
    场景 3(网络):禁网策略下 socket 连接被拒。

纪律:sandboxed 装饰发生在模块加载期(worker 子进程按 qualname 重放模块定位
原函数,函数体内装饰无法被解析);宿主脚本顶层保持 import-only,副作用收进
main guard(multiprocessing spawn 同款纪律)。

运行:
    uv run python examples/sandbox_demo.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from mainspring.tool import tool
from mainspring.types import ToolCall, ToolResult
from mainspring_sandbox import (
    BwrapEngine,
    SandboxPolicy,
    SeatbeltEngine,
    UnsupportedEngine,
    sandboxed,
)

# ------------------------------------------------------- 模块级工具与装配


def write_note(path: str, text: str) -> str:
    """把笔记写入指定路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return f"written:{target}"


def slow_burn(seconds: float) -> str:
    """慢工具:睡够指定秒数再返回。"""
    time.sleep(seconds)
    return "done"


def dial(host: str, port: int) -> str:
    """建立 TCP 连接后立即关闭。"""
    import socket

    with socket.create_connection((host, port), timeout=3):
        return "connected"


WORKSPACE = Path(tempfile.mkdtemp(prefix="sandbox_demo_"))
POLICY = SandboxPolicy(paths=(str(WORKSPACE / "inside"),), timeout_s=1.0)

plain_note = tool(write_note)
boxed_note = tool(sandboxed(POLICY)(write_note))
slow_boxed = tool(sandboxed(SandboxPolicy(timeout_s=0.5))(slow_burn))
net_boxed = tool(sandboxed(SandboxPolicy())(dial))


# ----------------------------------------------------------------- 演示流程


async def _execute(tool_instance: object, **arguments: object) -> ToolResult:
    call = ToolCall(
        id="demo",
        name=tool_instance.spec.name,  # type: ignore[attr-defined]
        arguments=json.dumps(arguments),
    )
    return await tool_instance.execute(call)  # type: ignore[attr-defined]


def _show(title: str, result: ToolResult) -> None:
    verdict = "is_error" if result.is_error else "ok"
    body = result.content.removeprefix("<tool_result>").removesuffix("</tool_result>").strip()
    print(f"  [{verdict}] {title}: {body[:160]}")


async def run() -> int:
    print("== 场景 1:白名单外写入,进程内 vs 沙箱 ==")
    by_plain = WORKSPACE / "outside_by_plain.txt"
    plain_result = await _execute(plain_note, path=str(by_plain), text="宿主权限落盘")
    print(f"  进程内:文件已落盘={by_plain.exists()}")
    _show("进程内", plain_result)
    by_sandbox = WORKSPACE / "outside_by_sandbox.txt"
    boxed_result = await _execute(boxed_note, path=str(by_sandbox), text="越权写入")
    print(f"  沙箱内:文件已落盘={by_sandbox.exists()}")
    _show("沙箱内", boxed_result)
    print("  (拦截发生在系统调用之前——越权文件从未落盘)")

    print("\n== 场景 2:超时真取消 ==")
    started = time.perf_counter()
    timed_out = await _execute(slow_boxed, seconds=30)
    elapsed = time.perf_counter() - started
    _show("沙箱(墙钟 0.5s,任务 30s)", timed_out)
    print(f"  实际耗时 {elapsed:.2f}s 即 terminate,而非等任务跑完 30s")
    from mainspring_sandbox.engine import _live_workers

    print(f"  残留 worker 进程:{len(_live_workers)}(terminate 后立即清空)")

    print("\n== 场景 3:禁网策略 ==")
    blocked = await _execute(net_boxed, host="127.0.0.1", port=1)
    _show("socket 连接(allow_network=False)", blocked)

    print("\n== 引擎能力探测(ADR-014 三档威胁模型)==")
    print("  ① 防误伤 SubprocessEngine: 全平台可用(本次演示使用)")
    for label, factory in (
        ("② 防恶意 BwrapEngine(Linux)", BwrapEngine),
        ("② 防恶意 SeatbeltEngine(macOS)", SeatbeltEngine),
    ):
        try:
            factory().check_available()
        except UnsupportedEngine as exc:
            print(f"  {label}: 本机不适用({exc})")
        else:
            print(f"  {label}: 可用")
    print("  ③ 任意代码 MicroVMEngine: v2 规划位,不写实现")

    scenario1_ok = plain_result.is_error is False and boxed_result.is_error is True
    scenario2_ok = timed_out.is_error is True and not _live_workers
    scenario3_ok = blocked.is_error is True
    print(
        f"\n结论:对照={'通过' if scenario1_ok else '失败'},"
        f"真取消={'通过' if scenario2_ok else '失败'},"
        f"禁网={'通过' if scenario3_ok else '失败'}"
    )
    return 0 if (scenario1_ok and scenario2_ok and scenario3_ok) else 1


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
