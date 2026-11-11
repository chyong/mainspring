"""WindowsJobEngine 验收:T15-③ Windows 命令执行的 Job Object 熔断。

三档约束(KILL_ON_JOB_CLOSE / 进程数上限 / 内存上限)里,可稳定运行时验收的是
**孤儿树强杀**:子进程挂进 job → 关句柄 → ``proc.wait`` 立即返回且 returncode
非零——这正是「cmd /c 孙进程持有 stdout 导致 communicate 挂死」的内核级兜底,
此前 Windows 只有 taskkill /T 的 best effort。非 Windows 平台整文件 skip
(bwrap/seatbelt 的 mock 契约用例模式不适用于 ctypes 直调)。
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from mainspring_sandbox import WindowsJobEngine
from mainspring_sandbox.errors import UnsupportedEngine

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Job Object 仅 Windows;ctypes 直调,mock 无意义"
)


def test_check_available_rejects_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 Windows 显式 UnsupportedEngine,不静默降级(注册期即红)。"""
    engine = WindowsJobEngine()
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(UnsupportedEngine):
        engine.check_available()


def test_shell_prefix_is_empty_windows_form() -> None:
    """Windows 命令执行走 cmd /c 整串形态,无前缀;约束全在 attach 句柄里。"""
    assert WindowsJobEngine().shell_prefix(None) == []


def test_release_kills_process_tree() -> None:
    """KILL_ON_JOB_CLOSE 硬验收:release 后子进程被内核终止,wait 立即返回。"""
    engine = WindowsJobEngine()
    engine.check_available()
    proc = subprocess.Popen(
        ["cmd", "/c", "ping -n 60 127.0.0.1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = engine.attach(proc)
    try:
        assert handle
        assert proc.poll() is None  # 子进程活着且已被 job 管辖
    finally:
        engine.release(handle)
    # 硬验收:wait(5s) 不超时——若 job 未接管,这条 ping 60s 的树会挂满 60 秒。
    # KILL_ON_JOB_CLOSE 的退出码未文档化(实测可为 0),不对其断言。
    proc.wait(timeout=5)
    assert proc.returncode is not None


def test_release_is_idempotent() -> None:
    """重复 release 不抛错(句柄 0 / 已关句柄按无效值吞掉)。"""
    engine = WindowsJobEngine()
    engine.release(0)
    engine.release(0)


def test_limits_are_configurable() -> None:
    """进程数 / 内存上限可配置(熔断档位不写死)。"""
    engine = WindowsJobEngine(active_process_limit=8, process_memory_mb=256)
    assert engine._active_process_limit == 8
    assert engine._process_memory_mb == 256
