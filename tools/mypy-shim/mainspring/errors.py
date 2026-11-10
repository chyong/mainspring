# 仅供 mypy 使用(见 types.py 顶部说明);覆盖面守卫在 test_server_agui。
from core.errors import AgentRunError as AgentRunError

__all__ = ["AgentRunError"]
