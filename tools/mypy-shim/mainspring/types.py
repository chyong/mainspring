# 仅供 mypy 使用:core/ 的导入名 mainspring 是 setuptools package-dir 映射,
# PEP 660 dynamic finder 无法被 mypy 静态解析,这里按 strict 的显式重导出惯例
# 做 shim(as 别名)。运行时禁止 import 本包——安装态的 mainspring 才是真身。
# 覆盖面守卫:tests/test_server_agui.py::test_mypy_shim_covers_apps_imports
from core.types import HookVerdict as HookVerdict
from core.types import Message as Message
from core.types import ModelResponse as ModelResponse
from core.types import RunConfig as RunConfig
from core.types import RunContext as RunContext
from core.types import RunEvent as RunEvent
from core.types import ToolCall as ToolCall
from core.types import ToolResult as ToolResult
from core.types import ToolSpec as ToolSpec
from core.types import Usage as Usage

__all__ = [
    "HookVerdict",
    "Message",
    "ModelResponse",
    "RunConfig",
    "RunContext",
    "RunEvent",
    "ToolCall",
    "ToolResult",
    "ToolSpec",
    "Usage",
]
