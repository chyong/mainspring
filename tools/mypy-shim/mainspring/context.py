# 仅供 mypy 使用(见 types.py 顶部说明);覆盖面守卫在 test_server_agui。
from core.context import (
    CompactResult as CompactResult,
)
from core.context import (
    ContextManager as ContextManager,
)
from core.context import (
    ContextPolicy as ContextPolicy,
)

__all__ = ["CompactResult", "ContextManager", "ContextPolicy"]
