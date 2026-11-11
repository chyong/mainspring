"""WindowsJobEngine:Windows Job Object 进程树约束(ADR-014 ② 档的 Windows 兑现)。

bwrap / seatbelt 都是 POSIX 阵营;Windows 上命令执行工具此前只能跑 ①防误伤档
(本机 shell 直跑,零隔离)。本引擎用内核 **Job Object** 补上 Windows 侧的真实
约束面——不是文件系统笼子(那是 AppContainer 的领域,代价另算),而是三类
失控熔断:

- ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``:job 句柄关闭时**内核级终止整棵进程树**
  ——``cmd.exe /c`` 派生孙进程持有 stdout 句柄导致 ``communicate()`` 挂死、
  ``taskkill /T`` 收不干净的的经典泄漏,在这里被内核兜底;
- ``JOB_OBJECT_LIMIT_ACTIVE_PROCESS``:进程数上限,防 fork 炸弹;
- ``JOB_OBJECT_LIMIT_PROCESS_MEMORY``:进程内存上限,防内存失控。

协议面:命令执行工具的 ``CommandEngine``(鸭子类型,零 import)——
``check_available()`` / ``shell_prefix()`` / ``env()`` 照常,外加一对
``attach(proc)`` / ``release(handle)``:宿主侧 Popen 之后把子进程挂进 job,
命令生命周期结束(正常或超时杀)时 ``release`` 关句柄,残留树被内核强杀。
纯 stdlib ctypes,零第三方依赖;Windows 10+ 支持嵌套 job(IDE / CI 已在
job 内时 assign 仍可用),真失败则显式抛 ``UnsupportedEngine``,不静默降级。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from typing import Any

from .errors import UnsupportedEngine

__all__ = ["WindowsJobEngine"]

_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x0000_0008
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x0000_0100
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x0000_2000
_JobObjectExtendedLimitInformation = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _IoCounters(ctypes.Structure):
    _fields_ = [("value", ctypes.c_ulonglong * 6)]


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("Reserved", wt.DWORD),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    try:
        return ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError as exc:  # pragma: no cover - Windows 上 WinDLL 恒可用
        raise UnsupportedEngine(f"kernel32 加载失败:{exc}") from exc


class WindowsJobEngine:
    """Windows 命令执行引擎:Job Object 进程树熔断(进程数 / 内存 / 孤儿强杀)。

    ``shell_prefix()`` 恒为空(Windows 命令执行走 ``cmd /c`` 整串形态,无前缀可加),
    隔离值全部在 ``attach``/``release`` 的句柄生命周期里——宿主侧 run_command
    通过可选 ``attach`` 钩子接入,鸭子类型零耦合。
    """

    name = "windows-job"

    def __init__(self, *, active_process_limit: int = 128, process_memory_mb: int = 1024) -> None:
        self._active_process_limit = active_process_limit
        self._process_memory_mb = process_memory_mb

    def check_available(self) -> None:
        """注册期能力探测:仅 Windows;非 Windows 显式报错,不静默降级。"""
        if sys.platform != "win32" or os.name != "nt":
            raise UnsupportedEngine(
                "WindowsJobEngine 仅在 Windows 可用;"
                "POSIX 请选 SubprocessEngine(默认)或 BwrapEngine(② 强隔离档)"
            )
        _kernel32()  # 加载失败在内部折算为 UnsupportedEngine

    def shell_prefix(self, policy: Any) -> list[str]:
        """Windows 无前缀形态:宿主侧 cmd /c 整串执行,job 约束在 attach 里。"""
        return []

    def env(self, policy: Any) -> dict[str, str]:
        """与命令执行工具 ① 档同口径的最小环境:PATH 保留(要能找到解释器),
        其余只透传 allowlist;两个 Python 稳定变量直接置位。"""
        env: dict[str, str] = {}
        for key in ("PATH", "SystemRoot", "COMSPEC", "PATHEXT", "TEMP", "TMP"):
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        env["PYTHONIOENCODING"] = "utf-8"  # Windows 控制台中文输出按 UTF-8 解码
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in getattr(policy, "env_allowlist", ()):
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        return env

    def attach(self, proc: Any) -> int:
        """把刚 Popen 的子进程(及其未来派生)挂进熔断 job,返回 job 句柄。

        句柄由宿主侧持有,命令生命周期结束时调 ``release``:KILL_ON_JOB_CLOSE
        让内核杀掉树内所有残留进程——包括持有 stdout 导致 communicate 挂死的孙进程。
        """
        kernel32 = _kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job or job == _INVALID_HANDLE_VALUE:
            raise UnsupportedEngine(f"CreateJobObjectW 失败(winerror={ctypes.get_last_error()})")
        limits = _ExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
        )
        limits.BasicLimitInformation.ActiveProcessLimit = self._active_process_limit
        limits.ProcessMemoryLimit = self._process_memory_mb * 1024 * 1024
        if not kernel32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            ctypes.windll.kernel32.CloseHandle(job)
            raise UnsupportedEngine(
                f"SetInformationJobObject 失败(winerror={ctypes.get_last_error()})"
            )
        process = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, proc.pid)
        if not process:
            ctypes.windll.kernel32.CloseHandle(job)
            raise UnsupportedEngine(
                f"OpenProcess(pid={proc.pid}) 失败(winerror={ctypes.get_last_error()})"
            )
        try:
            if not kernel32.AssignProcessToJobObject(job, process):
                raise UnsupportedEngine(
                    f"AssignProcessToJobObject 失败(winerror={ctypes.get_last_error()})"
                )
        finally:
            kernel32.CloseHandle(process)
        return int(job)

    def release(self, handle: int) -> None:
        """关闭 job 句柄:树内残留进程被内核强杀(KILL_ON_JOB_CLOSE);幂等。"""
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
