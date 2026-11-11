"""mainspring-sandbox:工具执行隔离外挂(M7 隔离层 / M8 引擎可插拔)。

core 提供工具执行的「管控」(能不能跑 / 该不该跑),本外挂补「能干什么」的隔离层:
`@sandboxed(policy)` 把同步函数包装成受限 worker 子进程执行,注册表 / Hook /
审批管道零感知,零改 core。

引擎分层(ADR-014):默认 `SubprocessEngine`(全平台、零第三方依赖、用户态 audit hook);
强隔离引擎按平台可选注入,缺引擎注册期显式报 `UnsupportedEngine`,不静默降级。
已知限制见 docs/adr/ADR-013-tool-execution-isolation.md 与 ADR-014。
"""

from .decorator import sandboxed
from .engine import SandboxEngine, SubprocessEngine
from .engines import BwrapEngine, SeatbeltEngine
from .errors import SandboxError, SandboxViolation, UnsupportedEngine
from .policy import SandboxPolicy
from .windows_job import WindowsJobEngine

__all__ = [
    "BwrapEngine",
    "SandboxEngine",
    "SandboxError",
    "SandboxPolicy",
    "SandboxViolation",
    "SeatbeltEngine",
    "SubprocessEngine",
    "UnsupportedEngine",
    "WindowsJobEngine",
    "sandboxed",
]
