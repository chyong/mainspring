# 仅供 mypy 使用(见 types.py 顶部说明);运行时禁止 import 本包。
from core.tool import Tool as Tool
from core.tool import ToolRegistry as ToolRegistry
from core.tool import tool as tool

__all__ = ["Tool", "ToolRegistry", "tool"]
