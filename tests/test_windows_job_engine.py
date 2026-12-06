"""WindowsJobEngine 验收:T15-③ Windows 命令执行的 Job Object 熔断。

三档约束(KILL_ON_JOB_CLOSE / 进程数上限 / 内存上限)里,可稳定运行时验收的是
**孤儿树强杀**:子进程挂进 job → 关句柄 → ``proc.wait`` 立即返回且 returncode
非零——这正是「cmd /c 孙进程持有 stdout 导致 communicate 挂死」的内核级兜底,
此前 Windows 只有 taskkill /T 的 best effort。非 Windows 平台整文件 skip
(bwrap/seatbelt 的 mock 契约用例模式不适用于 ctypes 直调)。

run_command 集成验收(attach/release 钩子真跑)也在此文件:命令执行工具与
sandbox 外挂互不 import,集成面只能由测试装配。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mainspring_coding_tools import SafetyPolicy, build_shell_tools

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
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


def test_build_shell_tools_accepts_job_engine(tmp_path: Path) -> None:
    """装配期:Job 引擎经 shell_prefix(空前缀) 通过形状校验,bash 工具可注册。"""
    tools = build_shell_tools(SafetyPolicy(tmp_path), engine=WindowsJobEngine())
    assert len(tools) == 1 and tools[0].spec.name == "bash"


def test_run_command_normal_path_loses_nothing(tmp_path: Path) -> None:
    """集成硬验收:attach 钩子真跑——命令挂进 job,正常路径结果与 ① 档无异。"""
    from mainspring_coding_tools.shell import run_command

    payload: dict[str, Any] = run_command(
        SafetyPolicy(tmp_path), 'python -c "print(1)"', engine=WindowsJobEngine()
    )
    assert payload["exit_code"] == 0
    assert "1" in payload["stdout"]
    assert payload["timed_out"] is False


def test_run_command_timeout_releases_job(tmp_path: Path) -> None:
    """超时路径:terminate → communicate → release;release 的 KILL_ON_JOB_CLOSE
    兜底杀树,run_command 本身按时返回。"""
    from mainspring_coding_tools import CommandPolicy
    from mainspring_coding_tools.shell import run_command

    payload: dict[str, Any] = run_command(
        SafetyPolicy(tmp_path),
        'python -c "import time; time.sleep(30)"',
        engine=WindowsJobEngine(),
        command_policy=CommandPolicy(timeout_s=1.0),
    )
    assert payload["timed_out"] is True
    assert payload["exit_code"] != 0
