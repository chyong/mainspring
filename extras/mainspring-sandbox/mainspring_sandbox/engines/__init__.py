"""平台强隔离引擎(ADR-014 ② 防恶意档)。

与 `SubprocessEngine` 的关系:继承它、只覆写 `command()`(外加 `check_available()`),
共享帧管道 / 超时真取消 / 错误帧回传一字不改。worker 的 stdin/stdout 单行 JSON
协议不因引擎而变——这是「引擎可插拔」的最小兑现面。

两个引擎都**不引入 Python 第三方依赖**:bwrap / sandbox-exec 是可选系统 CLI,
缺失即注册期 `UnsupportedEngine`,不静默降级。真机拦截验收按平台如实标注,
见 docs/guides/tool-isolation.md 与看板 T9-2。
"""

from .bwrap import BwrapEngine
from .seatbelt import SeatbeltEngine

__all__ = ["BwrapEngine", "SeatbeltEngine"]
