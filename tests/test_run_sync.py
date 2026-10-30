"""T1-8:run_sync 与事件循环边界。

覆盖:无循环(脚本)走 asyncio.run、已有循环(Notebook)走独立线程、
Ctrl+C 取消无悬挂任务(单元级 + 子进程 E2E)、两个场景示例脚本可运行。
"""

import asyncio
import contextlib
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
    result = Runner(sink=ListSink()).run_sync(_agent(), "hi")

    assert result.status == "finished"
    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "sync ok"


async def test_run_sync_inside_running_loop_uses_thread() -> None:
    result = Runner(sink=ListSink()).run_sync(_agent(), "hi")

    assert result.message is not None
    assert result.message.text_content() == "sync ok"
    assert not [thread for thread in threading.enumerate() if thread.name == "mainspring-run-sync"]


async def test_run_sync_inside_running_loop_propagates_error() -> None:
    agent = Agent(
        name="sync-error",
        instructions="简洁回答",
        model=TestModel([ModelAPIError("bad", error_type="invalid_request")]),
    )

    with pytest.raises(ModelAPIError):
        Runner(sink=ListSink()).run_sync(agent, "hi")


def test_wait_thread_cancels_tasks_on_interrupt() -> None:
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
    return subprocess.run(
        [sys.executable, str(ROOT / relative)],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=ROOT,
    )


def test_example_script_runs() -> None:
    completed = _run_script("examples/run_sync_script.py")

    assert completed.returncode == 0, completed.stderr
    assert "脚本内同步调用完成" in completed.stdout


def test_example_notebook_runs() -> None:
    completed = _run_script("examples/run_sync_notebook.py")

    assert completed.returncode == 0, completed.stderr
    assert "单元格内同步调用完成" in completed.stdout


def test_run_sync_ctrl_c_cancels_cleanly() -> None:
    started = time.monotonic()
    completed = _run_script("tests/scripts/run_sync_ctrlc.py", timeout=30.0)
    elapsed = time.monotonic() - started

    assert "interrupted cleanly" in completed.stdout
    assert completed.returncode == 0, completed.stderr
    # 慢模型需 30s;被取消后应立即退出,证明无悬挂任务
    assert elapsed < 15.0
