"""mainspring-sandbox:工具执行隔离外挂(M7,ADR-013)。

core 提供工具执行的「管控」(能不能跑 / 该不该跑),本外挂补「隔离」(能干什么):
`@sandboxed(policy)` 把同步函数包装成受限 worker 子进程执行,注册表 / Hook /
审批管道零感知,零改 core。已知限制见 docs/adr/ADR-013-tool-execution-isolation.md。
"""

from .decorator import sandboxed
from .errors import SandboxError, SandboxViolation
from .policy import SandboxPolicy

__all__ = [
    "SandboxError",
    "SandboxPolicy",
    "SandboxViolation",
    "sandboxed",
]
