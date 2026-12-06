"""T1-8:run_sync 与事件循环边界。

覆盖:无循环(脚本)走 asyncio.run、已有循环(Notebook)走独立线程、
Ctrl+C 取消无悬挂任务(单元级 + 子进程 E2E)、两个场景示例脚本可运行。
"""

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from mainspring import Agent, Runner
from mainspring.errors import ModelAPIError
from mainspring.model import TestModel
from mainspring.runner import _cancel_all, _wait_thread
from mainspring.types import RunEvent

ROOT = Path(__file__).resolve().parents[1]


class ListSink:
    """测试用 TracingSink:零控制台输出。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)


def _agent() -> Agent:
    return Agent(name="sync-demo", instructions="简洁回答", model=TestModel(["sync ok"]))


def test_run_sync_without_running_loop() -> None:
    """分支一:无事件循环的裸脚本 → 直接 asyncio.run,不引入额外线程。"""
    result = Runner(sink=ListSink()).run_sync(_agent(), "hi")

    assert result.status == "finished"
    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "sync ok"


async def test_run_sync_inside_running_loop_uses_thread() -> None:
    """分支二:已有循环(Notebook)不能 asyncio.run 套娃 → 转独立线程自建循环。

    断言「不留 mainspring-run-sync 线程」:用完必须 join,线程泄漏会拖垮长驻进程。
    """
    result = Runner(sink=ListSink()).run_sync(_agent(), "hi")

    assert result.message is not None
    assert result.message.text_content() == "sync ok"
    assert not [thread for thread in threading.enumerate() if thread.name == "mainspring-run-sync"]


async def test_run_sync_inside_running_loop_propagates_error() -> None:
    """线程路径上的异常必须原样抛回调用方,不能被线程边界吞成 None 结果。"""
    agent = Agent(
        name="sync-error",
        instructions="简洁回答",
        model=TestModel([ModelAPIError("bad", error_type="invalid_request")]),
    )

    with pytest.raises(ModelAPIError):
        Runner(sink=ListSink()).run_sync(agent, "hi")


def test_wait_thread_cancels_tasks_on_interrupt() -> None:
    """Ctrl+C 打在 join 上时,清理顺序必须先 cancel 回调、再抛 KeyboardInterrupt:
    中断先于清理会让后台循环带着未取消任务死掉。
    """
    loop = asyncio.new_event_loop()
    calls: list[str] = []

    class FakeThread:
        def __init__(self) -> None:
            self.joins = 0

        def join(self, timeout: float | None = None) -> None:
            self.joins += 1
            if self.joins == 1:
                raise KeyboardInterrupt

    def cancel() -> None:
        calls.append("cancel")
        _cancel_all(loop)

    try:
        with pytest.raises(KeyboardInterrupt):
            _wait_thread(FakeThread(), cancel)  # type: ignore[arg-type]
    finally:
        loop.close()

    assert calls == ["cancel"]


def test_cancel_all_cancels_pending_tasks() -> None:
    """_cancel_all 的两段式语义:先发出取消请求(cancelling),drain 之后才算
    真正取消(cancelled)——半途取消不等于立即生效。
    """
    loop = asyncio.new_event_loop()
    task = loop.create_task(asyncio.sleep(60))
    try:
        _cancel_all(loop)
        assert task.cancelling() == 1

        async def drain() -> None:
            with contextlib.suppress(asyncio.CancelledError):
                await task

        loop.run_until_complete(drain())
        assert task.cancelled()
    finally:
        loop.close()


def _run_script(relative: str, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    # 子进程一律按 UTF-8 收发:示例打印中文,而 CI 的 Windows runner 默认代码页是
    # cp1252——不钉住就会在子进程里 UnicodeEncodeError(本机 cp936 恰好掩盖了这一点)。
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(ROOT / relative)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=timeout,
        cwd=ROOT,
    )


def test_example_script_runs() -> None:
    """文档示例必须持续可跑:示例腐烂比 API 报错更伤信任。"""
    completed = _run_script("examples/run_sync_script.py")

    assert completed.returncode == 0, completed.stderr
    assert "脚本内同步调用完成" in completed.stdout


def test_example_notebook_runs() -> None:
    """Notebook 形态示例(已有事件循环)同样要在子进程真实跑一遍。"""
    completed = _run_script("examples/run_sync_notebook.py")

    assert completed.returncode == 0, completed.stderr
    assert "单元格内同步调用完成" in completed.stdout


def test_run_sync_ctrl_c_cancels_cleanly() -> None:
    """子进程级 E2E:真实进程里收到 Ctrl+C 后取消全部任务并干净退出。

    判定依据是耗时:慢模型要走满 30s,若取消失效(任务悬挂),
    进程要么超时被杀、要么耗时远超 15s。
    """
    started = time.monotonic()
    completed = _run_script("tests/scripts/run_sync_ctrlc.py", timeout=30.0)
    elapsed = time.monotonic() - started

    assert "interrupted cleanly" in completed.stdout
    assert completed.returncode == 0, completed.stderr
    # 慢模型需 30s;被取消后应立即退出,证明无悬挂任务
    assert elapsed < 15.0
