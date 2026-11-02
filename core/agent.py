"""Agent 声明面与 SkillSource 装配点:一次运行的全部意图在此声明,Runner 按声明装配执行。

T1-6 落地(§2.10 / §2.11):

    SkillSource  渐进披露知识源 Protocol(name + resolve)
    StaticSkill  core 自带极简实现(证明装配点可用、可测)
    Agent        声明式对象:name / instructions(静态或按 context 动态生成)/
                 model / model_settings / tools / skills / max_turns

职责边界:Agent 是纯声明 + 可选回调,自己不跑循环、不持有 run 状态;hooks /
allowed_tools / guardrails / context_policy 是 T2 / T3 管控能力的唯一注册位——
架构红线「循环体冻结」(M1):新增管控只扩注册点与对应模块,不改 runner 循环体。

依赖方向(RunContext 归 types.py 的原因):Agent 与 hooks / guardrails 都要引用
RunContext 作回调参数;若由本模块持有,agent↔hooks 会互相 import 成环,六轮终审
后统一收口到 types.py——依赖单向:本模块可 import 下游,下游不许回头。

system 常量区 = instructions + 各 skill.resolve 命中片段(按声明序,落常量区尾部),
每次 run 开始时求值一次;instructions 为 Callable 时在同一点以 ctx 调用。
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
    """渐进披露的知识 / 指令源(ADR-005):命中时返回注入 system 常量区的片段。

    契约:resolve 返回的字符串按声明序拼进常量区尾部;返回空列表 = 本 run 不注入,
    不是错误。片段落 system 常量区,随之享受「永不压缩」待遇(policy.keep_system),
    所以适合放每轮都必须可见的硬约束,而不是可以进历史摘要的大块背景知识。
    """

    name: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]: ...


@dataclass(frozen=True)
class StaticSkill:
    """core 自带极简 SkillSource:固定文本,恒命中,不读 ctx。

    定位是装配点的参照实现与测试桩,也是静态知识(人设 / 固定流程 / 输出约定)的
    声明式写法——需要按上下文动态披露时,才自己实现 SkillSource。
    """

    name: str
    text: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]:
        return [self.text]


class Agent(BaseModel):
    """Agent 声明(§2.11):运行时对象,不参与 yaml 反序列化(T1-11 装配器负责构建)。

    字段即契约:每个管控字段都是对应能力的唯一声明位,Runner 只从这里读配置装配
    管道——手工构造与 yaml 装配两条路径共用同一组字段,行为天然一致。
    生效节奏:hooks / allowed_tools / guardrails 随 T2-1~T2-3 生效,output_type 随
    T3-4 生效,context_policy 随 T3-7 生效(None = 不压缩,策略整体关闭的唯一开关)。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())

    name: str
    instructions: str | Callable[[RunContext[Any]], str]  # Callable 每 run 开始时以 ctx 求值一次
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
