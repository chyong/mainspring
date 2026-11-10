# 仅供 mypy 使用(见 types.py 顶部说明);覆盖面守卫在 test_server_skeleton。
from core.agent import Agent as Agent
from core.agent import StaticSkill as StaticSkill

__all__ = ["Agent", "StaticSkill"]
