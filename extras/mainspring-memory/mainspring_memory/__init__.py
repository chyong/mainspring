"""mainspring-memory:长期记忆外挂(M5,ADR-002:记忆不进 core,以外挂交付)。

实现形态「core 零改动」,全部复用 core 现成装配点:

    存储层(backend.py)   MemoryScope / MemoryRecord / MemoryBackend Protocol /
                          InMemoryBackend / SqliteBackend
    召回装配(skill.py)   MemorySkill:core SkillSource 的记忆实现,resolve 时检索
                          注入 system 常量区(享受 keep_system 永不压缩)
    写入路径(tools.py)   build_memory_tools:remember 工具工厂(模型自主写入)+
                          调用方直写 API(backend.add)
"""

from .backend import (
    InMemoryBackend,
    MemoryBackend,
    MemoryRecord,
    MemoryScope,
    SqliteBackend,
)
from .skill import MemorySkill
from .tools import build_memory_tools

__all__ = [
    "InMemoryBackend",
    "MemoryBackend",
    "MemoryRecord",
    "MemoryScope",
    "MemorySkill",
    "SqliteBackend",
    "build_memory_tools",
]
