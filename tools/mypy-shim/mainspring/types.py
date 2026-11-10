# 仅供 mypy 使用:core/ 的导入名 mainspring 是 setuptools package-dir 映射,
# PEP 660 dynamic finder 无法被 mypy 静态解析,这里按 strict 的显式重导出惯例
# 做 shim(as 别名)。运行时禁止 import 本包——安装态的 mainspring 才是真身。
# 覆盖面守卫:tests/test_server_skeleton.py::test_mypy_shim_covers_apps_imports
from core.types import RunEvent as RunEvent

__all__ = ["RunEvent"]
