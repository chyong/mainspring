# 仅供 mypy 使用(见 types.py 顶部说明);运行时禁止 import 本包。
from core.model import ChatModel as ChatModel

__all__ = ["ChatModel"]
