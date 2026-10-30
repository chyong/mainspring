"""Agent 声明与 SkillSource 装配点(RunContext 归 types.py,六轮终审防 agent↔hooks 环)。

T1-6 落地(§2.10 / §2.11):

    SkillSource  渐进披露知识源 Protocol(name + resolve)
    StaticSkill  core 自带极简实现(证明装配点可用、可测)
    Agent        声明式对象:name / instructions(静态或按 context 动态生成)/
                 model / model_settings / tools / skills / max_turns

system 常量区 = instructions + 各 skill.resolve 命中片段(按声明序,落常量区尾部)。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from .context import ContextPolicy
from .guardrails import Guardrail
from .hooks import Hook
from .model import ChatModel, ModelSettings
from .tool import Tool
from .types import RunContext

__all__ = ["Agent", "SkillSource", "StaticSkill"]


@runtime_checkable
class SkillSource(Protocol):
    """渐进披露的知识 / 指令源(ADR-005):命中时返回注入 system 常量区的片段。"""

    name: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]: ...


@dataclass(frozen=True)
class StaticSkill:
    """core 自带极简 SkillSource:固定文本,恒命中。"""

    name: str
    text: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]:
        return [self.text]


class Agent(BaseModel):
    """Agent 声明(§2.11):运行时对象,不参与 yaml 反序列化(T1-11 装配器负责构建)。

    hooks / allowed_tools / guardrails 随 T2-1~T2-3 生效,output_type 随 T3-4 生效,
    context_policy 随 T3-7 生效(None = 不压缩,策略整体关闭的唯一开关)。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())

    name: str
    instructions: str | Callable[[RunContext[Any]], str]
    model: ChatModel
    model_settings: ModelSettings | None = None  # temperature 等的唯一声明位
    tools: list[Tool] = []
    skills: list[SkillSource] = []
    hooks: list[Hook] = []  # T2-1:T2 工具级策略的唯一声明位(新增 Hook 不改循环体)
    allowed_tools: list[str] | None = None  # T2-2 白名单:精确名 + 通配符,None = 不启用
    guardrails: list[Guardrail] = []  # T2-3 输入 / 输出护栏(与主循环并行 fail-fast)
    output_type: type[BaseModel] | None = None  # T3-4 结构化输出:pydantic 模型即 schema
    context_policy: ContextPolicy | None = None  # T3-7 上下文压缩;None = 不压缩(整体关闭)
    max_turns: int = 20  # RunConfig.max_turns=None(未设置)时本值生效
