"""沙箱异常体系。

- `SandboxError`:宿主侧错误(注册期不可序列化 / worker 异常退出 / 策略违规回传),
  继承 core 的 `MainspringError`,与框架错误体系同源;
- `UnsupportedEngine`:注册期能力探测失败(平台缺 bwrap / seatbelt 等强隔离引擎),
  按 M2 能力标志纪律在发请求前抛出,绝不静默降级到更弱的引擎;
- `SandboxViolation`:worker 子进程内 audit hook 抛出的拦截信号,宿主侧永远不会
  直接见到它(跨进程后已折算为 SandboxError 错误帧)。
"""

from __future__ import annotations

from mainspring.errors import MainspringError

__all__ = ["SandboxError", "SandboxViolation", "UnsupportedEngine"]


class SandboxError(MainspringError):
    """沙箱装配或执行失败:注册期不可序列化、worker 异常退出、策略违规等。"""


class UnsupportedEngine(SandboxError):
    """所选沙箱引擎在当前平台不可用(注册期抛出,不静默降级)。"""


class SandboxViolation(Exception):
    """worker 内 audit hook 的拦截信号:被禁操作在系统调用前就被拒绝。"""
